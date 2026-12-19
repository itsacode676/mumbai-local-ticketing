
"""Fake payment gateway for the Mumbai Local Observability Hackathon."""

import asyncio
import os
import random

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from pydantic import BaseModel

from .logging_setup import install_correlation_middleware, setup_logging

log = setup_logging("mock-gateway")        # also initialises OpenTelemetry
from . import telemetry  # noqa: E402

app = FastAPI(title="Mock Payment Gateway", version="1.1.0")
install_correlation_middleware(app, log)

state = {"mode": "ok"}

# Configurable fault-injection settings
FLAKY_FAILURE_RATE = float(os.getenv("FLAKY_FAILURE_RATE", "0.27"))
FLAKY_SPIKE_MIN = float(os.getenv("FLAKY_SPIKE_MIN", "2"))
FLAKY_SPIKE_MAX = float(os.getenv("FLAKY_SPIKE_MAX", "6"))

LIMBO_DELAY_SECONDS = float(os.getenv("LIMBO_DELAY_SECONDS", "3.5"))

MYSTERY_FAILURE_RATE = float(os.getenv("MYSTERY_FAILURE_RATE", "0.15"))
MYSTERY_DELAY_MIN = float(os.getenv("MYSTERY_DELAY_MIN", "1.5"))
MYSTERY_DELAY_MAX = float(os.getenv("MYSTERY_DELAY_MAX", "4.5"))


class Charge(BaseModel):
    bookingId: str
    amount: float


class Mode(BaseModel):
    mode: str


def gateway_error(code: str, message: str):
    span = trace.get_current_span()
    span.set_attribute("app.error_code", code)
    span.set_status(Status(StatusCode.ERROR, code))
    log.error("charge failed: %s", code, extra={"error_code": code})
    return JSONResponse(
        status_code=503,
        content={
            "code": code,
            "message": message,
            "correlationId": "-"
        }
    )


@app.get("/health")
def health():
    return {
        "status": "UP",
        "service": "mock-gateway",
        "mode": state["mode"]
    }


@app.post("/charge")
async def charge(body: Charge):
    mode = state["mode"]
    trace.get_current_span().set_attributes({"booking.id": body.bookingId,
                                             "payment.amount_inr": body.amount})

    # Existing failure modes
    if mode == "down":
        return gateway_error("GATEWAY_DOWN", "Gateway is down")

    if mode == "slow":
        await asyncio.sleep(10)

    # Intermittent failures and random tail latency
    elif mode == "flaky":
        if random.random() < FLAKY_FAILURE_RATE:
            return gateway_error(
                "GATEWAY_INTERMITTENT_FAILURE",
                "Temporary gateway failure"
            )

        if random.random() < 0.30:
            await asyncio.sleep(
                random.uniform(FLAKY_SPIKE_MIN, FLAKY_SPIKE_MAX)
            )

    # Gateway approves only after the booking hold may have expired.
    # This intentionally creates a delayed-approval scenario.
    elif mode == "limbo":
        await asyncio.sleep(LIMBO_DELAY_SECONDS)

    # Combined hidden fault: intermittent 503 + random latency.
    elif mode == "mystery":
        await asyncio.sleep(
            random.uniform(MYSTERY_DELAY_MIN, MYSTERY_DELAY_MAX)
        )

        if random.random() < MYSTERY_FAILURE_RATE:
            return gateway_error(
                "MYSTERY_GATEWAY_FAILURE",
                "Unexpected payment gateway response"
            )

    log.info("charge approved", extra={"bookingId": body.bookingId, "amount_inr": body.amount})
    return {
        "status": "APPROVED",
        "bookingId": body.bookingId,
        "amount": body.amount
    }


@app.post("/admin/mode")
def set_mode(body: Mode):
    allowed_modes = (
        "ok",
        "down",
        "slow",
        "flaky",
        "limbo",
        "mystery"
    )

    if body.mode not in allowed_modes:
        return JSONResponse(
            status_code=400,
            content={
                "code": "VALIDATION_ERROR",
                "message": f"mode must be one of: {', '.join(allowed_modes)}",
                "correlationId": "-"
            }
        )

    previous, state["mode"] = state["mode"], body.mode
    # Audit trail of an operator action (like a deploy/config-change annotation in real life)
    log.warning("ADMIN gateway mode changed %s -> %s", previous, body.mode,
                extra={"admin_action": "set_mode", "mode_from": previous, "mode_to": body.mode})
    return {"mode": state["mode"]}


telemetry.instrument_app(app)
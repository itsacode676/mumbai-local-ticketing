
"""Payment business rules, including BR4 idempotency."""
import hashlib
import json
import logging
from decimal import Decimal

import httpx
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from . import config, telemetry
from .db import engine
from .errors import AppError
from .logging_setup import correlation_id_var

log = logging.getLogger("payment-service")
tracer = telemetry.tracer("payment-service")
_m = telemetry.meter("ticketing.payment")

# Gateway SLI: outcome = approved | declined | gateway_error (5xx) | timeout | unreachable
GATEWAY_CALLS = _m.create_counter("ticketing.gateway.requests", unit="{request}",
                                  description="Calls to the payment gateway by outcome / error code")
GATEWAY_DURATION = _m.create_histogram("ticketing.gateway.duration", unit="s",
                                       description="Payment gateway call latency")
PAYMENT_RESULTS = _m.create_counter("ticketing.payment.results", unit="{payment}",
                                    description="payment-service outcomes incl. idempotent replays")
PAYMENT_INR = _m.create_counter("ticketing.payment.inr", unit="{INR}",
                                description="Rupees charged (approved) or failed, by outcome")


def _json(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def process_payment(
    booking_id: str,
    amount: Decimal,
    idempotency_key: str,
) -> dict:
    """BR4: replay identical requests; reject key reuse with a different body."""
    if engine is None:
        raise AppError(503, "DATABASE_UNAVAILABLE", "Payment database is not configured")
    trace.get_current_span().set_attributes({"booking.id": booking_id,
                                             "payment.amount_inr": float(amount)})

    request_body = {
        "bookingId": booking_id,
        "amount": format(amount, ".2f"),
    }
    request_hash = hashlib.sha256(_json(request_body).encode()).hexdigest()

    # Claim the key using its database primary key. A concurrent request with
    # the same key will be handled by the duplicate-key path below.
    try:
        with engine.begin() as conn:
            conn.execute(
                text("""
                    INSERT INTO idempotency_keys
                        (idem_key, request_hash, status)
                    VALUES (:key, :request_hash, 'IN_PROGRESS')
                """),
                {"key": idempotency_key, "request_hash": request_hash},
            )
    except IntegrityError:
        with engine.connect() as conn:
            row = conn.execute(
                text("""
                    SELECT request_hash, status, response_code, response_body
                    FROM idempotency_keys
                    WHERE idem_key = :key
                """),
                {"key": idempotency_key},
            ).mappings().first()

        if row is None:
            raise AppError(503, "PAYMENT_STATE_UNAVAILABLE", "Could not read payment state")

        if row["request_hash"] != request_hash:
            PAYMENT_RESULTS.add(1, {"outcome": "idempotency_key_reused", "error_code": "IDEMPOTENCY_KEY_REUSED"})
            raise AppError(
                422,
                "IDEMPOTENCY_KEY_REUSED",
                "Idempotency-Key was already used with a different request",
            )

        if row["status"] == "IN_PROGRESS":
            PAYMENT_RESULTS.add(1, {"outcome": "in_progress", "error_code": "REQUEST_IN_PROGRESS"})
            raise AppError(
                409,
                "REQUEST_IN_PROGRESS",
                "A request with this Idempotency-Key is still processing",
            )

        
        saved_body = row["response_body"]
        if isinstance(saved_body, str):
            saved_body = json.loads(saved_body)

        response_code = int(row["response_code"])

        if response_code >= 400:
            raise AppError(
                response_code,
                saved_body.get("code", "PAYMENT_FAILED"),
                saved_body.get("message", "Payment failed"),
            )

        PAYMENT_RESULTS.add(1, {"outcome": "replay", "error_code": "NONE"})
        trace.get_current_span().set_attribute("idempotency.replayed", True)
        log.info("Idempotent payment replay for booking %s", booking_id,
                 extra={"bookingId": booking_id})
        return saved_body


    # Prevent another idempotency key from charging the same booking.
    # Reserve the booking before contacting the gateway.
    try:
        with engine.begin() as conn:
            conn.execute(
                text("""
                    INSERT INTO payments (booking_id, amount, status)
                    VALUES (:booking_id, :amount, 'PROCESSING')
                """),
                {"booking_id": booking_id, "amount": amount},
            )
    except IntegrityError:
        body = {
            "code": "PAYMENT_ALREADY_EXISTS",
            "message": "A payment already exists for this booking",
        }
        with engine.begin() as conn:
            conn.execute(
                text("""
                    UPDATE idempotency_keys
                    SET status = 'DONE', response_code = 409, response_body = :body
                    WHERE idem_key = :key
                """),
                {"key": idempotency_key, "body": _json(body)},
            )
        PAYMENT_RESULTS.add(1, {"outcome": "duplicate", "error_code": body["code"]})
        raise AppError(409, body["code"], body["message"])

    cid = correlation_id_var.get()
    gateway_url = config.GATEWAY_URL.rstrip("/") + "/charge"

    gateway_body, gw_outcome, gw_code = None, "approved", "NONE"
    with tracer.start_as_current_span("payment.gateway.charge", kind=trace.SpanKind.INTERNAL,
                                      set_status_on_exception=False) as gw_span, \
            telemetry.Timer() as t:
        gw_span.set_attributes({"booking.id": booking_id, "payment.amount_inr": float(amount),
                                "peer.service": "mock-gateway",
                                "gateway.timeout_s": config.GATEWAY_TIMEOUT_SECONDS})
        try:
            response = httpx.post(
                gateway_url,
                json={"bookingId": booking_id, "amount": float(amount)},
                headers={"X-Correlation-Id": cid},
                timeout=config.GATEWAY_TIMEOUT_SECONDS,
            )
            if response.status_code >= 400:
                try:
                    gw_code = response.json().get("code", f"HTTP_{response.status_code}")
                except ValueError:
                    gw_code = f"HTTP_{response.status_code}"
            response.raise_for_status()
            gateway_body = response.json()
        except httpx.TimeoutException:
            gw_outcome, gw_code = "timeout", "GATEWAY_TIMEOUT"
        except httpx.HTTPStatusError:
            gw_outcome = "gateway_error"
        except (httpx.HTTPError, ValueError) as exc:
            gw_outcome, gw_code = "unreachable", type(exc).__name__.upper()
        t.__exit__()
        if gateway_body is not None and str(gateway_body.get("status", "APPROVED")).upper() != "APPROVED":
            gw_outcome, gw_code = "declined", str(gateway_body.get("status")).upper()
        gw_span.set_attributes({"gateway.outcome": gw_outcome, "gateway.error_code": gw_code,
                                "gateway.duration_s": round(t.seconds, 3)})
        if gw_outcome not in ("approved", "declined"):
            gw_span.set_status(Status(StatusCode.ERROR, gw_code))
        GATEWAY_CALLS.add(1, {"outcome": gw_outcome, "error_code": gw_code})
        GATEWAY_DURATION.record(t.seconds, {"outcome": gw_outcome})
        log.log(logging.INFO if gw_outcome == "approved" else logging.WARNING,
                "gateway charge %s in %.2fs (%s)", gw_outcome, t.seconds, gw_code,
                extra={"bookingId": booking_id, "gateway_outcome": gw_outcome,
                       "error_code": gw_code, "gateway_duration_s": round(t.seconds, 3),
                       "amount_inr": float(amount)})

    if gateway_body is None:
        PAYMENT_RESULTS.add(1, {"outcome": "gateway_failed", "error_code": gw_code})
        PAYMENT_INR.add(float(amount), {"outcome": "failed"})
        body = {
            "code": "PAYMENT_GATEWAY_UNAVAILABLE",
            "message": "Payment gateway is unavailable",
        }
        with engine.begin() as conn:
            # The gateway being down is retryable: do NOT mark the idempotency
            # key as DONE, and remove the payment reservation. Otherwise a
            # retry with the SAME key after the gateway recovers would be
            # replayed forever as the cached 503 and could never succeed.
            # Compare to booking-service's db.idem_drop() for the same pattern.
            conn.execute(
                text("DELETE FROM payments WHERE booking_id = :booking_id"),
                {"booking_id": booking_id},
            )
            conn.execute(
                text("DELETE FROM idempotency_keys WHERE idem_key = :key"),
                {"key": idempotency_key},
            )
        raise AppError(503, body["code"], body["message"])

    PAYMENT_RESULTS.add(1, {"outcome": "charged", "error_code": "NONE"})
    PAYMENT_INR.add(float(amount), {"outcome": "charged"})
    result = {
        "bookingId": booking_id,
        "amount": format(amount, ".2f"),
        "status": gateway_body.get("status", "APPROVED"),
    }
    with engine.begin() as conn:
        conn.execute(
            text("""
                UPDATE payments
                SET status = 'CONFIRMED', gateway_response = :gateway_response
                WHERE booking_id = :booking_id
            """),
            {
                "booking_id": booking_id,
                "gateway_response": _json(gateway_body),
            },
        )
        conn.execute(
            text("""
                UPDATE idempotency_keys
                SET status = 'DONE', response_code = 201, response_body = :body
                WHERE idem_key = :key
            """),
            {"key": idempotency_key, "body": _json(result)},
        )

    return result

"""Business-outcome SLIs for the booking funnel (Prometheus via OTLP).

Cardinality rule: labels are ONLY route_corridor (western|central|harbour|other),
status (HELD|CONFIRMED|CANCELLED|EXPIRED), outcome, stage, result and error_code
(a fixed set of codes). Never bookingId, seat_no, customerEmail or Idempotency-Key -
those live on spans and logs, and exemplars carry the trace_id to get to them.

Prometheus names (after the Collector's OTLP -> Prometheus translation):
  ticketing_booking_transitions_total{route_corridor,status}
  ticketing_booking_rejections_total{route_corridor,stage,error_code}
  ticketing_payments_total{route_corridor,outcome,error_code}
  ticketing_payment_duration_seconds_bucket{route_corridor,outcome}
  ticketing_idempotency_events_total{result}
  ticketing_refund_required_total{route_corridor}
  ticketing_refund_required_inr_total{route_corridor}
  ticketing_revenue_inr_total{route_corridor}
  ticketing_notification_dispatch_total{type,result}
  ticketing_bookings_current{route_corridor,status}          (gauge, from booking_db)
  ticketing_limbo_bookings{route_corridor} / ticketing_limbo_inr{route_corridor}   (gauges)
"""
import logging

from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.metrics import CallbackOptions, Observation

from . import db, telemetry

log = logging.getLogger("booking-service")
_m = telemetry.meter("ticketing.booking")

BOOKING_TRANSITIONS = _m.create_counter(
    "ticketing.booking.transitions", unit="{booking}",
    description="Booking state changes (HELD, CONFIRMED, CANCELLED, EXPIRED)")
BOOKING_REJECTIONS = _m.create_counter(
    "ticketing.booking.rejections", unit="{request}",
    description="Booking requests refused, by stage and business error code")
PAYMENTS = _m.create_counter(
    "ticketing.payments", unit="{payment}",
    description="Pay attempts seen by booking-service, by outcome and error code")
PAY_DURATION = _m.create_histogram(
    "ticketing.payment.duration", unit="s",
    description="End-to-end pay latency (claim -> charge -> seat confirm -> CONFIRMED)")
IDEMPOTENCY = _m.create_counter(
    "ticketing.idempotency.events", unit="{request}",
    description="Idempotent replays vs 409 in-progress vs 422 key-reuse conflicts")
REFUND_REQUIRED = _m.create_counter(
    "ticketing.refund_required", unit="{booking}",
    description="Paid but no ticket issued (hold expired mid-payment) - money in limbo")
REFUND_REQUIRED_INR = _m.create_counter(
    "ticketing.refund_required.inr", unit="{INR}",
    description="Rupees taken without issuing a ticket")
REVENUE_INR = _m.create_counter(
    "ticketing.revenue.inr", unit="{INR}", description="Rupees for CONFIRMED bookings")
NOTIFICATIONS = _m.create_counter(
    "ticketing.notification.dispatch", unit="{notification}",
    description="Best-effort notification calls from booking-service (delivered / failed)")


def _bookings_current(_: CallbackOptions):
    try:
        with suppress_instrumentation():          # no DB spans for a metrics scrape
            rows = db.count_by_event_status()
    except Exception:
        return []
    return [Observation(n, {"route_corridor": telemetry.corridor_of(e), "status": s})
            for e, s, n in rows]


def _limbo(kind: str):
    def cb(_: CallbackOptions):
        try:
            with suppress_instrumentation():
                rows = db.limbo_by_event()
        except Exception:
            return []
        seen = {telemetry.corridor_of(e): (n, inr) for e, n, inr in rows}
        # report 0 for every corridor so "no limbo" is a real 0, not an absent series
        return [Observation(seen.get(c, (0, 0.0))[0 if kind == "count" else 1],
                            {"route_corridor": c})
                for c in telemetry.CORRIDORS.values()]
    return cb


_m.create_observable_gauge("ticketing.bookings.current", [_bookings_current], unit="{booking}",
                           description="Bookings in booking_db by corridor and state")
_m.create_observable_gauge("ticketing.limbo.bookings", [_limbo("count")], unit="{booking}",
                           description="Bookings paid without a ticket, awaiting refund")
_m.create_observable_gauge("ticketing.limbo.inr", [_limbo("inr")], unit="{INR}",
                           description="Rupees currently in limbo (paid, no ticket)")

"""Business rules for this service live here (one function per rule).

Tag every rule with its id, for example:
    # BR1: a seat belongs to one booking at a time
and write a test named test_BR1_... so the report can trace rule -> code -> test.

The rule checks themselves are the WHERE clauses in db.py; a refused UPDATE changes nothing.
Only after that do we read the seats, to explain the refusal (404 vs 409, which seat).

Observability (Track 3):
  * hold      -> stores the hold request's traceparent with the seat row
  * expiry    -> one `seat.expiry_sweep` span per sweep that released something, with a
                 Span Link to EVERY originating hold (i.e. back to the booking's trace)
  * confirm   -> if the hold is gone, a `seat.hold_lost` span links to the sweep that
                 released it: REFUND_REQUIRED trace -> expiry sweep -> original booking
"""
import logging
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Optional

from opentelemetry import trace
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.trace import Status, StatusCode

from . import config, db, telemetry
from .errors import AppError

log = logging.getLogger("seat-service")
tracer = telemetry.tracer("seat-service")
_m = telemetry.meter("ticketing.seat")

SEAT_HOLDS = _m.create_counter("ticketing.seat.holds", unit="{request}",
                               description="Hold requests by corridor and result")
HOLD_EXPIRIES = _m.create_counter("ticketing.seat.hold_expiries", unit="{seat}",
                                  description="Seats released by the BR2 expiry job")
SEAT_CONFIRMS = _m.create_counter("ticketing.seat.confirms", unit="{request}",
                                  description="Confirm (sell) requests: sold vs hold_lost")


def _seats_current(_: CallbackOptions):
    try:
        with suppress_instrumentation():
            rows = db.count_by_event_status()
    except Exception:
        return []
    return [Observation(n, {"route_corridor": telemetry.corridor_of(e), "status": s})
            for e, s, n in rows]


_m.create_observable_gauge("ticketing.seats.current", [_seats_current], unit="{seat}",
                           description="Seat inventory by corridor and status")

# booking_id -> traceparent of the expiry sweep that released its hold (bounded, in memory)
_RELEASED_BY: "OrderedDict[str, str]" = OrderedDict()
_RELEASED_BY_MAX = 5000


def _remember_release(booking_id: str, traceparent: Optional[str]) -> None:
    if not booking_id or not traceparent:
        return
    _RELEASED_BY[booking_id] = traceparent
    _RELEASED_BY.move_to_end(booking_id)
    while len(_RELEASED_BY) > _RELEASED_BY_MAX:
        _RELEASED_BY.popitem(last=False)


def _now() -> datetime:
    """Naive UTC, whole seconds (MySQL DATETIME has no fraction, so what we return is what we store)."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _iso(t) -> Optional[str]:
    if isinstance(t, str):  # SQLite (tests) returns DATETIME as text
        t = datetime.fromisoformat(t)
    return t.isoformat() + "Z" if t else None


def _require_seats(event_id: int, seat_nos: list[str]) -> dict[str, dict]:
    """404 if the event or any seat does not exist; else the seats' current state."""
    if not db.event_exists(event_id):
        raise AppError(404, "EVENT_NOT_FOUND", f"Event {event_id} does not exist")
    found = db.get_seats(event_id, seat_nos)
    missing = [s for s in seat_nos if s not in found]
    if missing:
        raise AppError(404, "SEAT_NOT_FOUND", f"Seat {', '.join(missing)} does not exist for event {event_id}")
    return found


def _seats_phrase(seat_nos: list[str]) -> str:
    return f"Seat {seat_nos[0]} is" if len(seat_nos) == 1 else f"Seats {', '.join(seat_nos)} are"


def _result(booking_id: str, event_id: int, seat_nos: list[str], status: str, **extra) -> dict:
    return {"bookingId": booking_id, "eventId": event_id, "seats": seat_nos, "status": status, **extra}


def _tag(booking_id: str, event_id: int, seat_nos: list[str]) -> str:
    corridor = telemetry.corridor_of(event_id)
    trace.get_current_span().set_attributes({
        "booking.id": booking_id, "booking.event_id": event_id,
        "booking.route_corridor": corridor, "booking.seats": seat_nos})
    return corridor


def list_seats(event_id: int) -> list[dict]:
    if not db.event_exists(event_id):
        raise AppError(404, "EVENT_NOT_FOUND", f"Event {event_id} does not exist")
    return [{k: v for k, v in {**s, "holdExpiresAt": _iso(s["holdExpiresAt"])}.items()
             if k != "holdTraceparent"} for s in db.list_seats(event_id)]


# BR1: a seat belongs to one booking at a time (all requested seats are held, or none)
def hold_seats(booking_id: str, event_id: int, seat_nos: list[str]) -> dict:
    corridor = _tag(booking_id, event_id, seat_nos)
    expires_at = _now() + timedelta(seconds=config.HOLD_SECONDS)
    if not db.hold_seats(event_id, seat_nos, booking_id, expires_at, telemetry.current_traceparent()):
        try:
            found = _require_seats(event_id, seat_nos)
        except AppError as exc:
            SEAT_HOLDS.add(1, {"route_corridor": corridor, "result": "not_found",
                               "error_code": exc.code})
            raise
        held = [s for s in seat_nos if found[s]["status"] == db.HELD]
        sold = [s for s in seat_nos if found[s]["status"] == db.SOLD]
        parts = ([f"{_seats_phrase(held)} already held"] if held else []) + \
                ([f"{_seats_phrase(sold)} already sold"] if sold else [])
        detail = "; ".join(parts) or "A seat was taken by another booking"
        SEAT_HOLDS.add(1, {"route_corridor": corridor, "result": "conflict",
                           "error_code": "SEAT_UNAVAILABLE"})
        raise AppError(409, "SEAT_UNAVAILABLE", detail)
    SEAT_HOLDS.add(1, {"route_corridor": corridor, "result": "held", "error_code": "NONE"})
    log.info("seats held", extra={"bookingId": booking_id, "seats": seat_nos,
                                  "route_corridor": corridor, "holdSeconds": config.HOLD_SECONDS})
    return _result(booking_id, event_id, seat_nos, db.HELD, holdExpiresAt=_iso(expires_at))


# BR2: a seat is sold only while this booking's hold is still valid; a retry of a sale is a no-op
def confirm_seats(booking_id: str, event_id: int, seat_nos: list[str]) -> dict:
    corridor = _tag(booking_id, event_id, seat_nos)
    if not db.confirm_seats(event_id, seat_nos, booking_id, _now()):
        found = _require_seats(event_id, seat_nos)
        lost = [s for s in seat_nos
                if not (found[s]["bookingId"] == booking_id and found[s]["status"] in (db.HELD, db.SOLD))]
        detail = (f"{_seats_phrase(lost)} no longer held by this booking" if lost
                  else "The hold has expired")
        hold_tps = {found[s]["holdTraceparent"] for s in seat_nos
                    if found[s]["bookingId"] == booking_id and found[s]["holdTraceparent"]}
        _record_hold_lost(booking_id, corridor, seat_nos, detail, next(iter(hold_tps), None))
        raise AppError(409, "HOLD_EXPIRED", detail)
    SEAT_CONFIRMS.add(1, {"route_corridor": corridor, "result": "sold"})
    return _result(booking_id, event_id, seat_nos, db.SOLD)


def _record_hold_lost(booking_id: str, corridor: str, seat_nos: list[str], detail: str,
                      hold_tp: Optional[str] = None) -> None:
    """The money side already succeeded (confirm only comes after a charge): this is the seat
    half of a REFUND_REQUIRED. Link to the expiry sweep that took the seats away."""
    sweep_tp = _RELEASED_BY.get(booking_id)
    links = telemetry.links_from([
        (hold_tp, {"link.reason": "original seat hold (expired before payment completed)",
                   "booking.id": booking_id}),
        (sweep_tp, {"link.reason": "hold released by expiry sweep", "booking.id": booking_id})])
    with tracer.start_as_current_span("seat.hold_lost", links=links) as span:
        span.set_attributes({"booking.id": booking_id, "booking.route_corridor": corridor,
                             "booking.seats": seat_nos, "ticketing.refund_required": True,
                             "seat.released_by_expiry_sweep": bool(sweep_tp)})
        span.set_status(Status(StatusCode.ERROR, "HOLD_EXPIRED before confirm"))
        SEAT_CONFIRMS.add(1, {"route_corridor": corridor, "result": "hold_lost"})
        log.warning("confirm rejected: hold lost before payment completed (%s)", detail,
                    extra={"bookingId": booking_id, "seats": seat_nos, "route_corridor": corridor,
                           "error_code": "HOLD_EXPIRED",
                           "expiry_sweep_trace_id": sweep_tp.split("-")[1] if sweep_tp else "-"})


# BR2: a paid (SOLD) seat is never released; releasing twice is a no-op
def release_seats(booking_id: str, event_id: int, seat_nos: list[str]) -> dict:
    _tag(booking_id, event_id, seat_nos)
    _require_seats(event_id, seat_nos)  # seats are never deleted, so this check cannot go stale
    released = db.release_seats(event_id, seat_nos, booking_id)
    return _result(booking_id, event_id, seat_nos, db.AVAILABLE, releasedCount=released)


# BR2: a hold expires after HOLD_SECONDS; a paid (SOLD) seat is never released
def expire_holds() -> dict:
    """One sweep. Silent (no spans) when nothing is due, so the 5-second job does not flood
    Tempo; when it releases holds, the sweep span links back to every originating booking."""
    now = _now()
    with suppress_instrumentation():
        due = db.find_expired_holds(now)
    if not due:
        return {"expiredCount": 0}

    bookings: dict[str, dict] = {}
    for row in due:
        b = bookings.setdefault(row["booking_id"] or "-", {
            "event_id": row["event_id"], "seats": [], "tp": row["hold_traceparent"]})
        b["seats"].append(row["seat_no"])

    links = telemetry.links_from(
        (b["tp"], {"booking.id": bid, "link.reason": "hold placed by this booking"})
        for bid, b in bookings.items())
    with tracer.start_as_current_span("seat.expiry_sweep", links=links) as span:
        expired = db.expire_holds(now)
        sweep_tp = telemetry.current_traceparent()
        span.set_attributes({"seat.expired_count": expired,
                             "seat.expired_bookings": list(bookings)[:50],
                             "job.name": "expiry_job"})
        for bid, b in bookings.items():
            corridor = telemetry.corridor_of(b["event_id"])
            HOLD_EXPIRIES.add(len(b["seats"]), {"route_corridor": corridor})
            _remember_release(bid, sweep_tp)
            log.info("hold expired: seats released", extra={
                "bookingId": bid, "seats": b["seats"], "route_corridor": corridor,
                "hold_trace_id": b["tp"].split("-")[1] if b["tp"] else "-"})
    return {"expiredCount": expired}

"""OpenTelemetry bootstrap shared by every Mumbai Local service.

MASTER COPY lives in services/_shared/telemetry.py and is copied into each
service's app/ folder by scripts/sync_shared.py (each Docker build context only
sees its own service folder). Edit the master, then run the sync script.

What it sets up, once per process:
  * Traces  -> OTLP/HTTP -> otel-collector -> Tempo
  * Metrics -> OTLP/HTTP -> otel-collector -> Prometheus (with trace exemplars)
  * Logs    -> OTLP/HTTP -> otel-collector -> Loki   (trace_id / span_id attached)
  * Auto-instrumentation for FastAPI (server spans), httpx (client spans, W3C
    traceparent injection) and SQLAlchemy (MySQL spans).
  * PII hygiene in-process: e-mails / phone numbers are masked in span
    attributes, span events, span status and log records BEFORE export. The
    Collector repeats the redaction as a second line of defence.

If OTEL_EXPORTER_OTLP_ENDPOINT is not set (unit tests, local runs) the SDK is
still installed but nothing is exported, so the business code paths are the same.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from typing import Any, Iterable

# Stable HTTP semantic conventions: http.server.request.duration (seconds),
# http.route, http.response.status_code ... must be set before instrumentors import.
os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")

from opentelemetry import metrics, trace  # noqa: E402
from opentelemetry._logs import set_logger_provider  # noqa: E402
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler  # noqa: E402
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor  # noqa: E402
from opentelemetry.sdk.metrics import MeterProvider  # noqa: E402
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader  # noqa: E402
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View  # noqa: E402
from opentelemetry.sdk.resources import Resource  # noqa: E402
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import BatchSpanProcessor  # noqa: E402
from opentelemetry.trace import Link, SpanContext, Status, StatusCode, TraceFlags  # noqa: E402

SERVICE_NAMESPACE = "mumbai-local"

_state: dict[str, Any] = {"initialised": False, "service": None, "log_handler": None}

# --------------------------------------------------------------------------- PII
_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")
# Indian mobile numbers (optionally +91 / 0 prefixed)
# Bounded by NON-alphanumerics so hex trace/span ids and UUIDs are never mistaken for phones.
_PHONE_RE = re.compile(r"(?<![0-9A-Za-z])(?:\+?91[\s-]?|0)?([6-9])\d{5}(\d{4})(?![0-9A-Za-z])")
# Fields that are identifiers by construction: never redacted.
_NEVER_REDACT = {"trace_id", "span_id", "hold_trace_id", "expiry_sweep_trace_id", "bookingId",
                 "paymentId", "correlationId"}


def redact(value: Any) -> Any:
    """Mask e-mails (r***@example.com) and phone numbers (9*****1234) inside strings."""
    if isinstance(value, str):
        if "@" in value:
            value = _EMAIL_RE.sub(r"\1***@\2", value)
        return _PHONE_RE.sub(r"\1*****\2", value)
    if isinstance(value, (list, tuple)):
        return type(value)(redact(v) for v in value)
    return value


def mask_email(email: str | None) -> str:
    """'rahul.sharma@gmail.com' -> 'r***@gmail.com' (safe to put on spans/logs)."""
    if not email or "@" not in email:
        return "unknown"
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


def customer_ref(email: str | None) -> str:
    """Stable pseudonymous id for a customer (sha256 prefix), never the e-mail itself."""
    if not email:
        return "unknown"
    return "cust_" + hashlib.sha256(email.strip().lower().encode()).hexdigest()[:12]


_NEVER_REDACT_SPAN = {"booking.id", "payment.id", "app.correlation_id"}


class PiiRedactingSpanProcessor(SpanProcessor):
    """Runs BEFORE the exporting processor: rewrites span attributes, event attributes
    and the status description so no raw e-mail / phone number leaves the process."""

    def on_end(self, span) -> None:  # span is a ReadableSpan (SDK _Span)
        try:
            from opentelemetry.attributes import BoundedAttributes
            from opentelemetry.sdk.trace import Event

            attrs = span._attributes
            if attrs:
                clean = {k: (v if k in _NEVER_REDACT_SPAN else redact(v)) for k, v in attrs.items()}
                if clean != dict(attrs):
                    span._attributes = BoundedAttributes(attributes=clean, immutable=True)
            if span._events:
                new_events = []
                changed = False
                for ev in span._events:
                    ev_attrs = dict(ev.attributes or {})
                    clean = {k: redact(v) for k, v in ev_attrs.items()}
                    changed |= clean != ev_attrs
                    new_events.append(Event(ev.name, clean, ev.timestamp))
                if changed:
                    from opentelemetry.sdk.util import BoundedList
                    span._events = BoundedList.from_seq(span._events.maxlen, new_events)
            if span._status and span._status.description:
                desc = redact(span._status.description)
                if desc != span._status.description:
                    span._status = Status(span._status.status_code, desc)
        except Exception:  # redaction must never break the request
            logging.getLogger(__name__).debug("span redaction failed", exc_info=True)


# ----------------------------------------------------------------------- logging
_STD_LOG_ATTRS = set(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime"}


class PiiLogFilter(logging.Filter):
    """Masks PII in the formatted message and in every `extra=` field."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            record.msg, record.args = redact(msg), None
            for key, val in list(record.__dict__.items()):
                if key not in _STD_LOG_ATTRS and key not in _NEVER_REDACT and isinstance(val, (str, list, tuple)):
                    setattr(record, key, redact(val))
        except Exception:
            pass
        return True


class TraceContextFilter(logging.Filter):
    """Adds trace_id / span_id to console JSON logs (the OTLP log record carries them natively)."""

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = trace.get_current_span().get_span_context()
        record.trace_id = format(ctx.trace_id, "032x") if ctx.is_valid else "-"
        record.span_id = format(ctx.span_id, "016x") if ctx.is_valid else "-"
        return True


def install_log_pipeline(logger: logging.Logger) -> None:
    """Attach PII + trace filters and the OTLP handler to a service logger (idempotent)."""
    logger.filters = [f for f in logger.filters
                      if not isinstance(f, (PiiLogFilter, TraceContextFilter))]
    logger.addFilter(TraceContextFilter())
    logger.addFilter(PiiLogFilter())
    handler = _state.get("log_handler")
    if handler is not None and handler not in logger.handlers:
        logger.addHandler(handler)


# ------------------------------------------------------------------------ setup
def _exporting() -> bool:
    return bool(os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")) and \
        os.getenv("OTEL_SDK_DISABLED", "false").lower() != "true"


def init(service_name: str, service_version: str = "1.0.0") -> None:
    """Install tracer, meter and logger providers once per process."""
    if _state["initialised"]:
        return
    _state.update(initialised=True, service=service_name)

    resource = Resource.create({
        "service.name": service_name,
        "service.namespace": SERVICE_NAMESPACE,
        "service.version": service_version,
        "deployment.environment": os.getenv("DEPLOY_ENV", "hackathon-local"),
    })
    exporting = _exporting()

    # Traces
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(PiiRedactingSpanProcessor())
    if exporting:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(tracer_provider)

    # Metrics (exemplars: SDK default filter is trace_based -> sampled spans attach trace_id)
    readers = []
    if exporting:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        readers.append(PeriodicExportingMetricReader(
            OTLPMetricExporter(),
            export_interval_millis=int(os.getenv("OTEL_METRIC_EXPORT_INTERVAL", "10000"))))
    latency_buckets = [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 10, 15]
    views = [
        View(instrument_name="http.server.request.duration",
             aggregation=ExplicitBucketHistogramAggregation(latency_buckets)),
        View(instrument_name="http.client.request.duration",
             aggregation=ExplicitBucketHistogramAggregation(latency_buckets)),
        View(instrument_name="ticketing.*.duration",
             aggregation=ExplicitBucketHistogramAggregation(latency_buckets)),
    ]
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=readers, views=views))

    # Logs
    logger_provider = LoggerProvider(resource=resource)
    if exporting:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    set_logger_provider(logger_provider)
    _state["log_handler"] = LoggingHandler(level=logging.INFO, logger_provider=logger_provider)

    # Outbound HTTP: client spans + W3C traceparent injection on every httpx call
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    HTTPXClientInstrumentor().instrument()


def instrument_app(app) -> None:
    """Server spans + http.server.request.duration for a FastAPI app."""
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    try:  # skip the noisy per-chunk ASGI 'http send/receive' child spans
        FastAPIInstrumentor.instrument_app(app, exclude_spans=["receive", "send"])
    except TypeError:
        FastAPIInstrumentor.instrument_app(app)


def instrument_engine(engine) -> None:
    """MySQL spans (db.system, db.statement WITHOUT bound values) for one SQLAlchemy engine."""
    if engine is None or getattr(engine, "_otel_instrumented", False):
        return
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
    SQLAlchemyInstrumentor().instrument(engine=engine, enable_commenter=False)
    engine._otel_instrumented = True


def tracer(name: str | None = None):
    return trace.get_tracer(name or _state.get("service") or "mumbai-local")


def meter(name: str | None = None):
    return metrics.get_meter(name or _state.get("service") or "mumbai-local")


# ----------------------------------------------------------- domain helpers
CORRIDORS = {1: "western", 2: "central", 3: "harbour"}


def corridor_of(event_id: Any) -> str:
    """Bounded label: event id -> Mumbai Local corridor (western / central / harbour)."""
    try:
        return CORRIDORS.get(int(event_id), "other")
    except (TypeError, ValueError):
        return "other"


def current_traceparent() -> str | None:
    """W3C traceparent of the active span, e.g. to store next to a seat hold."""
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return None
    return f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-{int(ctx.trace_flags):02x}"


def link_from_traceparent(tp: str | None, attributes: dict | None = None) -> Link | None:
    """Turn a stored traceparent back into a Span Link."""
    if not tp:
        return None
    try:
        _, trace_id, span_id, flags = tp.split("-")
        ctx = SpanContext(trace_id=int(trace_id, 16), span_id=int(span_id, 16),
                          is_remote=True, trace_flags=TraceFlags(int(flags, 16)))
        return Link(ctx, attributes or {})
    except (ValueError, AttributeError):
        return None


def links_from(traceparents: Iterable[tuple[str | None, dict]]) -> list[Link]:
    return [lk for lk in (link_from_traceparent(tp, a) for tp, a in traceparents) if lk]


def annotate_error(code: str, status_code: int, message: str = "") -> None:
    """Put the business error code on the active (server) span."""
    span = trace.get_current_span()
    span.set_attribute("app.error_code", code)
    if status_code >= 500:
        span.set_status(Status(StatusCode.ERROR, redact(message)[:200]))


class Timer:
    """with Timer() as t: ...; t.seconds"""

    def __enter__(self):
        self._t0 = time.perf_counter()
        self.seconds = 0.0
        return self

    def __exit__(self, *exc):
        self.seconds = time.perf_counter() - self._t0
        return False

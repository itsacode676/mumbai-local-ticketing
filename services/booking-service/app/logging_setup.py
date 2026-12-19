"""JSON logs to the console AND to Loki (OTLP), with correlation id, trace_id and span_id
on every line and PII masked before anything is written.

MASTER COPY: services/_shared/logging_setup.py (synced into each service by scripts/sync_shared.py).
"""
import logging
import sys
from contextvars import ContextVar

from pythonjsonlogger import jsonlogger

from . import telemetry

correlation_id_var: ContextVar[str] = ContextVar("correlation_id", default="-")


class _CorrelationFilter(logging.Filter):
    def filter(self, record):
        record.correlationId = correlation_id_var.get()
        return True


def install_correlation_middleware(app, log: logging.Logger) -> None:
    """X-Correlation-Id in/out + one access log line per request.

    The correlation id is also put on the server span (app.correlation_id) so Tempo can be
    searched with the id a commuter sees in the UI, and every log line carries it.
    """
    import time
    import uuid

    from fastapi import Request
    from opentelemetry import trace

    @app.middleware("http")
    async def correlation_middleware(request: Request, call_next):
        cid = request.headers.get("X-Correlation-Id") or str(uuid.uuid4())
        correlation_id_var.set(cid)
        trace.get_current_span().set_attribute("app.correlation_id", cid)
        t0 = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Correlation-Id"] = cid
        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:   # lets the UI / curl user jump straight to the trace
            response.headers["X-Trace-Id"] = format(ctx.trace_id, "032x")
        route = request.scope.get("route")
        log.info("%s %s -> %s", request.method, request.url.path, response.status_code,
                 extra={"http_method": request.method, "url_path": request.url.path,
                        "http_route": getattr(route, "path", request.url.path),
                        "http_status": response.status_code,
                        "duration_ms": round((time.perf_counter() - t0) * 1000, 1)})
        return response


def setup_logging(service_name: str) -> logging.Logger:
    telemetry.init(service_name)          # idempotent: providers are created once per process
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(jsonlogger.JsonFormatter(
        "%(asctime)s %(levelname)s %(name)s %(correlationId)s %(trace_id)s %(span_id)s %(message)s"))
    logger = logging.getLogger(service_name)
    logger.handlers = [handler]
    logger.filters = [f for f in logger.filters if not isinstance(f, _CorrelationFilter)]
    logger.addFilter(_CorrelationFilter())
    telemetry.install_log_pipeline(logger)   # + trace ids, PII mask, OTLP handler
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger

"""Generate Grafana dashboards + Unified Alerting rules (provisioned as code).

    python scripts/gen_grafana.py      # then: docker compose restart grafana

Outputs
  observability/grafana/dashboards/mumbai-local-sre.json
  observability/grafana/dashboards/telemetry-pipeline.json
  observability/grafana/provisioning/alerting/mumbai-local-alerts.json
"""
import json
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "observability" / "grafana"
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}
TEMPO = {"type": "tempo", "uid": "tempo"}
GRAFANA_URL = "http://localhost:3000"
SRE_UID = "mumbai-local-sre"

_id = 0


def nid():
    global _id
    _id += 1
    return _id


# --------------------------------------------------------------------------- links
def explore_url(ds: dict, query: str, query_type: str | None = None, frm="now-30m") -> str:
    q = {"refId": "A", "datasource": ds, "expr" if ds is PROM or ds is LOKI else "query": query}
    if query_type:
        q["queryType"] = query_type
    panes = {"a": {"datasource": ds["uid"], "queries": [q], "range": {"from": frm, "to": "now"}}}
    return f"{GRAFANA_URL}/explore?schemaVersion=1&orgId=1&panes=" + urllib.parse.quote(
        json.dumps(panes, separators=(",", ":")))


def tempo_link(traceql: str) -> str:
    return explore_url(TEMPO, traceql, "traceql")


def loki_link(logql: str) -> str:
    return explore_url(LOKI, logql)


# ---------------------------------------------------------------------- panel kit
def tgt(expr, legend="", ref="A", exemplar=False, instant=False, fmt=None):
    t = {"datasource": PROM, "expr": expr, "legendFormat": legend, "refId": ref,
         "exemplar": exemplar, "range": not instant, "instant": instant}
    if fmt:
        t["format"] = fmt
    return t


DUP_TAP = "PAYMENT_IN_PROGRESS|BOOKING_NOT_PAYABLE"   # 409s from duplicate taps


def stat(title, expr, unit="short", x=0, y=0, w=4, h=4, thresholds=None, decimals=None,
         desc="", color_mode="background", links=None, no_traffic=None):
    p = {"id": nid(), "type": "stat", "title": title, "description": desc, "datasource": PROM,
         "gridPos": {"x": x, "y": y, "w": w, "h": h},
         "targets": [tgt(expr, instant=False)],
         "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                     "colorMode": color_mode, "graphMode": "area", "textMode": "value",
                     "justifyMode": "center"},
         "fieldConfig": {"defaults": {"unit": unit, "color": {"mode": "thresholds"},
                                      "thresholds": {"mode": "absolute", "steps": thresholds or [
                                          {"color": "green", "value": None}]}},
                         "overrides": []}}
    if decimals is not None:
        p["fieldConfig"]["defaults"]["decimals"] = decimals
    if no_traffic:
        # a ratio with no denominator is "unknown", not "0 % = everything failing": the query
        # returns nothing (denominator filtered with > 0) and the tile says so in neutral grey
        p["targets"] = [tgt(expr, instant=True)]
        p["options"]["graphMode"] = "none"
        p["fieldConfig"]["defaults"]["noValue"] = no_traffic
        # empty tile takes the base (-inf) threshold colour: make that neutral grey and move the
        # original base colour (red) to start at 0, so a real 0 % is still red
        steps = p["fieldConfig"]["defaults"]["thresholds"]["steps"]
        if steps and steps[0]["value"] is None:
            steps[0] = {"color": steps[0]["color"], "value": 0}
            steps.insert(0, {"color": "#5a5f6b", "value": None})
        p["fieldConfig"]["defaults"]["mappings"] = [{"type": "special", "options": {
            "match": "nan", "result": {"text": no_traffic, "color": "text"}}}]
    if links:
        p["links"] = links
    return p


def ts(title, targets, unit="short", x=0, y=0, w=12, h=8, desc="", stack=False, links=None,
       overrides=None, draw="line", min0=True):
    p = {"id": nid(), "type": "timeseries", "title": title, "description": desc,
         "datasource": PROM, "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": targets,
         "options": {"legend": {"displayMode": "table", "placement": "bottom",
                                "calcs": ["lastNotNull", "max"]},
                     "tooltip": {"mode": "multi", "sort": "desc"}},
         "fieldConfig": {"defaults": {"unit": unit, "custom": {
             "drawStyle": draw, "lineWidth": 2, "fillOpacity": 15 if stack else 5,
             "showPoints": "never", "spanNulls": True,
             "stacking": {"mode": "normal" if stack else "none", "group": "A"}}},
             "overrides": overrides or []}}
    if min0:
        p["fieldConfig"]["defaults"]["min"] = 0
    if links:
        p["links"] = links
    return p


def row(title, y, collapsed=False):
    return {"id": nid(), "type": "row", "title": title, "collapsed": collapsed,
            "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}


def logs(title, expr, x=0, y=0, w=12, h=9, desc=""):
    return {"id": nid(), "type": "logs", "title": title, "description": desc, "datasource": LOKI,
            "gridPos": {"x": x, "y": y, "w": w, "h": h},
            "targets": [{"datasource": LOKI, "expr": expr, "refId": "A", "queryType": "range"}],
            "options": {"showTime": True, "wrapLogMessage": True, "enableLogDetails": True,
                        "sortOrder": "Descending", "dedupStrategy": "none",
                        "prettifyLogMessage": False}}


def traces_table(title, traceql, x=0, y=0, w=12, h=9, desc="", limit=20):
    return {"id": nid(), "type": "table", "title": title, "description": desc, "datasource": TEMPO,
            "gridPos": {"x": x, "y": y, "w": w, "h": h},
            "targets": [{"datasource": TEMPO, "refId": "A", "queryType": "traceql",
                         "query": traceql, "limit": limit, "tableType": "traces"}]}


def bar_gauge(title, targets, unit="short", x=0, y=0, w=8, h=8, desc="", thresholds=None):
    return {"id": nid(), "type": "bargauge", "title": title, "description": desc,
            "datasource": PROM, "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": targets,
            "options": {"orientation": "horizontal", "displayMode": "gradient",
                        "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "showUnfilled": True},
            "fieldConfig": {"defaults": {"unit": unit, "min": 0, "decimals": 0, "color": {"mode": "thresholds"},
                                         "thresholds": {"mode": "absolute", "steps": thresholds or [
                                             {"color": "green", "value": None}]}},
                            "overrides": []}}


RED, ORANGE, GREEN, YELLOW = "red", "orange", "green", "yellow"
corr = 'route_corridor=~"$corridor"'

# ======================================================================= SRE dashboard
TQL_LIMBO = '{ span.ticketing.refund_required = true }'
TQL_SLOW_GW = '{ name = "payment.gateway.charge" && (duration > 1s || status = error) }'
TQL_BOOKING = '{ span.booking.id = "$booking_id" }'

y = 0
p = []
p.append(row("🚆 Commuter outcomes — is money turning into tickets?", y)); y += 1
p += [
    stat("Booking completion (15m)",
         f'sum(increase(ticketing_booking_transitions_total{{status="CONFIRMED",{corr}}}[15m])) / '
         f'(sum(increase(ticketing_booking_transitions_total{{status="HELD",{corr}}}[15m])) > 0)',
         "percentunit", 0, y, thresholds=[{"color": RED, "value": None}, {"color": ORANGE, "value": 0.6},
                                          {"color": GREEN, "value": 0.8}], decimals=1,
         desc="CONFIRMED / HELD over 15 min. Holds that never get paid (abandoned) also lower it. "
              "Shows 'No traffic' when nobody booked in the window (not a fake 0 %).",
         no_traffic="No traffic"),
    stat("Payment success (5m, excl. duplicate taps)",
         f'sum(rate(ticketing_payments_total{{outcome="success",{corr}}}[5m])) / '
         f'(sum(rate(ticketing_payments_total{{error_code!~"{DUP_TAP}",{corr}}}[5m])) > 0)',
         "percentunit", 4, y, thresholds=[{"color": RED, "value": None}, {"color": ORANGE, "value": 0.9},
                                          {"color": GREEN, "value": 0.97}], decimals=1,
         desc="Successful payments / real payment attempts, last 5 min. Duplicate taps refused by the "
              "idempotency guard (409 PAYMENT_IN_PROGRESS / BOOKING_NOT_PAYABLE) are protection working, "
              "not failures: they are on the idempotency panel. 'No traffic' = no payments.",
         no_traffic="No traffic"),
    stat("₹ in limbo NOW (paid, no ticket)", f'sum(ticketing_limbo_inr{{{corr}}}) or vector(0)', "currencyINR", 8, y,
         thresholds=[{"color": GREEN, "value": None}, {"color": RED, "value": 1}], decimals=0,
         desc="Rupees taken by the gateway where seat confirmation failed (REFUND_REQUIRED). Must be 0.",
         links=[{"title": "Open REFUND_REQUIRED traces", "url": tempo_link(TQL_LIMBO), "targetBlank": True}]),
    stat("Paid-without-ticket bookings", f'sum(ticketing_limbo_bookings{{{corr}}}) or vector(0)', "short", 12, y,
         thresholds=[{"color": GREEN, "value": None}, {"color": RED, "value": 1}], decimals=0),
    stat("Gateway p95 (5m)",
         'histogram_quantile(0.95, sum by (le) (rate(ticketing_gateway_duration_seconds_bucket[5m])))',
         "s", 16, y, thresholds=[{"color": GREEN, "value": None}, {"color": ORANGE, "value": 1},
                                 {"color": RED, "value": 2.5}], decimals=2),
    stat("Revenue confirmed (1h)", f'sum(increase(ticketing_revenue_inr_total{{{corr}}}[1h])) or vector(0)',
         "currencyINR", 20, y, decimals=0, color_mode="value"),
]
y += 4
p += [
    ts("Booking funnel by state (per min)", [
        tgt(f'sum by (status) (rate(ticketing_booking_transitions_total{{{corr}}}[2m])) * 60', "{{status}}")],
        "short", 0, y, 12, 8, desc="HELD → CONFIRMED / CANCELLED / EXPIRED transitions per minute",
        overrides=[{"matcher": {"id": "byName", "options": n},
                    "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": c}}]}
                   for n, c in [("CONFIRMED", "green"), ("HELD", "blue"), ("EXPIRED", "orange"),
                                ("CANCELLED", "purple")]]),
    bar_gauge("Confirmed bookings by corridor (1h)", [
        tgt(f'sum by (route_corridor) (increase(ticketing_booking_transitions_total{{status="CONFIRMED",{corr}}}[1h]))',
            "{{route_corridor}}", instant=True)], "short", 12, y, 6, 8),
    bar_gauge("Seats available by corridor", [
        tgt(f'sum by (route_corridor) (ticketing_seats_current{{status="AVAILABLE",{corr}}})',
            "{{route_corridor}}", instant=True)], "short", 18, y, 6, 8),
]
y += 8

p.append(row("💸 ₹ at risk — REFUND_REQUIRED / silent limbo", y)); y += 1
p += [
    ts("₹ in limbo (paid, no ticket) by corridor", [
        tgt(f'sum by (route_corridor) (ticketing_limbo_inr{{{corr}}})', "{{route_corridor}} (stock)"),
        tgt(f'sum by (route_corridor) (increase(ticketing_refund_required_inr_total{{{corr}}}[5m]))',
            "{{route_corridor}} new in 5m", "B", exemplar=True)],
        "currencyINR", 0, y, 12, 8,
        desc="Stock = all un-refunded limbo money. 'new in 5m' has exemplars: click a dot to open the trace.",
        links=[{"title": "REFUND_REQUIRED traces", "url": tempo_link(TQL_LIMBO), "targetBlank": True}]),
    traces_table("REFUND_REQUIRED traces (click → waterfall)", TQL_LIMBO, 12, y, 12, 8),
]
y += 8
p += [
    logs("REFUND_REQUIRED & hold-lost logs (masked PII, linked to traces)",
         '{service_namespace="mumbai-local"} | error_code=~"REFUND_REQUIRED|HOLD_EXPIRED" or severity_text="ERROR"',
         0, y, 24, 8),
]
y += 8

p.append(row("🏦 Payment gateway — latency & failures (SLO: 99% success, p95 < 2s)", y)); y += 1
p += [
    ts("Gateway latency p50 / p95 / p99 (exemplars → trace)", [
        tgt('histogram_quantile(0.50, sum by (le) (rate(ticketing_gateway_duration_seconds_bucket[2m])))', "p50"),
        tgt('histogram_quantile(0.95, sum by (le) (rate(ticketing_gateway_duration_seconds_bucket[2m])))', "p95",
            "B", exemplar=True),
        tgt('histogram_quantile(0.99, sum by (le) (rate(ticketing_gateway_duration_seconds_bucket[2m])))', "p99", "C")],
        "s", 0, y, 12, 8, links=[{"title": "Slow / failed gateway calls", "url": tempo_link(TQL_SLOW_GW),
                                  "targetBlank": True}]),
    ts("Gateway calls by outcome / error code (per min)", [
        tgt('sum by (outcome, error_code) (rate(ticketing_gateway_requests_total[2m])) * 60',
            "{{outcome}} {{error_code}}")], "short", 12, y, 12, 8, stack=True,
        overrides=[{"matcher": {"id": "byRegexp", "options": "approved.*"},
                    "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": "green"}}]}]),
]
y += 8
p += [
    ts("Gateway error-budget burn rate (SLO 99%)", [
        tgt('(1 - (sum(rate(ticketing_gateway_requests_total{outcome="approved"}[5m])) / '
            '(sum(rate(ticketing_gateway_requests_total[5m]))) > 0)) / 0.01', "burn 5m"),
        tgt('(1 - (sum(rate(ticketing_gateway_requests_total{outcome="approved"}[30m])) / '
            '(sum(rate(ticketing_gateway_requests_total[30m]))) > 0)) / 0.01', "burn 30m", "B")],
        "short", 0, y, 12, 8, desc="1 = spending budget exactly on schedule. Alert at 5m>10 AND 30m>5.",
        overrides=[]),
    traces_table("Slowest / failed gateway calls", TQL_SLOW_GW, 12, y, 12, 8),
]
y += 8

p.append(row("🔁 Double-tap retries, 409 / 422 storms & idempotency", y)); y += 1
p += [
    ts("Idempotency: replays vs conflicts (per min)", [
        tgt('sum by (result) (rate(ticketing_idempotency_events_total[2m])) * 60', "{{result}}")],
        "short", 0, y, 8, 8, stack=True),
    ts("Rejections by stage / error code (per min)", [
        tgt(f'sum by (stage, error_code) (rate(ticketing_booking_rejections_total{{{corr}}}[2m])) * 60',
            "{{stage}} {{error_code}}")], "short", 8, y, 8, 8, stack=True),
    ts("Seat holds: held vs conflict, and expiries (per min)", [
        tgt(f'sum by (result) (rate(ticketing_seat_holds_total{{{corr}}}[2m])) * 60', "hold {{result}}"),
        tgt(f'sum(rate(ticketing_seat_hold_expiries_total{{{corr}}}[2m])) * 60', "seats expired", "B")],
        "short", 16, y, 8, 8),
]
y += 8

p.append(row("⚙️ Service RED (all 5 services) + notification drops", y)); y += 1
p += [
    ts("Requests / s by service", [
        tgt('sum by (service_name) (rate(http_server_request_duration_seconds_count{http_route!="/health"}[2m]))',
            "{{service_name}}")], "reqps", 0, y, 8, 8),
    ts("5xx error ratio by service", [
        tgt('sum by (service_name) (rate(http_server_request_duration_seconds_count{http_response_status_code=~"5.."}[2m])) / '
            '(sum by (service_name) (rate(http_server_request_duration_seconds_count{http_route!="/health"}[2m])) > 0)',
            "{{service_name}}")], "percentunit", 8, y, 8, 8),
    ts("p95 latency by service (exemplars)", [
        tgt('histogram_quantile(0.95, sum by (le, service_name) (rate(http_server_request_duration_seconds_bucket{http_route!="/health"}[2m])))',
            "{{service_name}}", exemplar=True)], "s", 16, y, 8, 8),
]
y += 8
p += [
    ts("Notifications: delivered vs failed (per min)", [
        tgt('sum by (result) (rate(ticketing_notification_dispatch_total[2m])) * 60', "booking→notify {{result}}"),
        tgt('sum by (result) (rate(ticketing_notifications_total[2m])) * 60', "provider {{result}}", "B")],
        "short", 0, y, 12, 8),
    {"id": nid(), "type": "nodeGraph", "title": "Service map (from 100% of spans, pre-sampling)",
     "datasource": TEMPO, "gridPos": {"x": 12, "y": y, "w": 12, "h": 8},
     "targets": [{"datasource": TEMPO, "refId": "A", "queryType": "serviceMap"}]},
]
y += 8

p.append(row("🔎 Drill-down: one booking end to end (paste a bookingId in the box at the top)", y)); y += 1
p += [
    # exact match on a dictionary-encoded column: cheap even when the box is empty (returns nothing)
    traces_table("Traces for this bookingId (create → hold → pay → gateway; open seat.hold_lost → Links for the expiry sweep)",
                 '{ span.booking.id = "$booking_id" }', 0, y, 12, 9,
                 desc="Paste a bookingId (from the logs on the right or the REFUND_REQUIRED row) into the "
                      "bookingId box. Empty box = no traces."),
    # empty box: newest booking log lines from every service (pick an id); filled: that booking only
    logs("Logs for this bookingId — every service (empty box = latest bookings, copy an id from here)",
         '{service_namespace="mumbai-local"} | bookingId=~"${booking_id}.*" | bookingId!=""', 12, y, 12, 9),
]
y += 9

sre = {
    "uid": SRE_UID, "title": "Mumbai Local SRE — Booking Funnel, Gateway & ₹ at Risk",
    "tags": ["mumbai-local", "sre", "track3"], "timezone": "browser", "schemaVersion": 39,
    "refresh": "10s", "time": {"from": "now-30m", "to": "now"}, "editable": True,
    "graphTooltip": 1,
    "links": [
        {"title": "Telemetry pipeline & savings", "type": "link", "url": "/d/telemetry-pipeline",
         "icon": "dashboard"},
        {"title": "REFUND_REQUIRED traces", "type": "link", "url": tempo_link(TQL_LIMBO), "targetBlank": True,
         "icon": "external link"},
    ],
    "templating": {"list": [
        {"name": "corridor", "label": "Corridor", "type": "custom", "multi": True, "includeAll": True,
         "allValue": ".*", "query": "western,central,harbour,other",
         "current": {"selected": True, "text": ["All"], "value": ["$__all"]}},
        {"name": "booking_id", "label": "bookingId", "type": "textbox", "query": "",
         "current": {"text": "", "value": ""}},
    ]},
    "annotations": {"list": [
        {"name": "Fault injection / admin actions", "datasource": LOKI, "enable": True,
         "iconColor": "red", "expr": '{service_namespace="mumbai-local"} |= "ADMIN"',
         "titleFormat": "admin action", "textFormat": "{{__line__}}"},
        {"name": "REFUND_REQUIRED", "datasource": LOKI, "enable": True, "iconColor": "orange",
         "expr": '{service_name="booking-service"} | error_code="REFUND_REQUIRED"',
         "titleFormat": "REFUND_REQUIRED", "textFormat": "booking {{bookingId}} ₹{{amount_inr}}"},
    ]},
    "panels": p,
}

# ================================================================ pipeline dashboard
_id = 0
y = 0
q = [row("📉 Telemetry savings — what the Collector received vs what we stored", y)]; y += 1
q += [
    stat("Spans dropped / sampled away (15m)",
         '1 - sum(increase(otelcol_exporter_sent_spans{exporter="otlp/tempo"}[15m])) / '
         'clamp_min(sum(increase(otelcol_receiver_accepted_spans{receiver="otlp"}[15m])), 1)',
         "percentunit", 0, y, 6, 5, decimals=1, color_mode="value",
         desc="Health-probe spans filtered + routine 200s tail-sampled. Errors/slow/limbo are kept 100%."),
    stat("Log lines dropped (15m)",
         '1 - sum(increase(otelcol_exporter_sent_log_records{exporter="otlphttp/loki"}[15m])) / '
         'clamp_min(sum(increase(otelcol_receiver_accepted_log_records{receiver="otlp"}[15m])), 1)',
         "percentunit", 6, y, 6, 5, decimals=1, color_mode="value", desc="/health access logs removed"),
    stat("Active Prometheus series", 'prometheus_tsdb_head_series', "short", 12, y, 6, 5, color_mode="value",
         desc="Bounded labels only: corridor/status/outcome/error_code. No bookingId/seat/email."),
    stat("Highest-cardinality ticketing metric (series)",
         'max(count by (__name__) ({__name__=~"ticketing_.*"}))', "short", 18, y, 6, 5, color_mode="value"),
]
y += 5
q += [
    ts("Spans: received vs exported to Tempo (per s)", [
        tgt('sum(rate(otelcol_receiver_accepted_spans{receiver="otlp"}[2m]))', "received from apps"),
        tgt('sum(rate(otelcol_exporter_sent_spans{exporter="otlp/tempo"}[2m]))', "stored in Tempo", "B")],
        "short", 0, y, 12, 8),
    ts("Log records: received vs exported to Loki (per s)", [
        tgt('sum(rate(otelcol_receiver_accepted_log_records{receiver="otlp"}[2m]))', "received from apps"),
        tgt('sum(rate(otelcol_exporter_sent_log_records{exporter="otlphttp/loki"}[2m]))', "stored in Loki", "B")],
        "short", 12, y, 12, 8),
]
y += 8
q += [
    ts("Noise filtered at the Collector (per s)", [
        tgt('sum(rate(otelcol_processor_filter_spans_filtered[2m]))', "spans dropped (/health, pool connect)"),
        tgt('sum(rate(otelcol_processor_filter_logs_filtered[2m]))', "logs dropped (/health, 2xx access logs)", "B")],
        "short", 0, y + 8, 12, 8),
    ts("Tail-sampling decisions by policy", [
        tgt('sum by (policy, sampled) (rate(otelcol_processor_tail_sampling_count_traces_sampled[2m]))',
            "{{policy}} sampled={{sampled}}")], "short", 0, y, 12, 8),
    ts("Series per ticketing metric (cardinality watch)", [
        tgt('sort_desc(count by (__name__) ({__name__=~"ticketing_.*"}))', "{{__name__}}")],
        "short", 12, y, 12, 8),
]
y += 8
pipeline = {
    "uid": "telemetry-pipeline", "title": "Telemetry Pipeline — Hygiene & Savings",
    "tags": ["mumbai-local", "otel", "track3"], "schemaVersion": 39, "refresh": "10s",
    "time": {"from": "now-30m", "to": "now"}, "editable": True, "panels": q,
    "links": [{"title": "Mumbai Local SRE", "type": "link", "url": f"/d/{SRE_UID}", "icon": "dashboard"}],
}

# ==================================================================== alert rules
DASH = f"{GRAFANA_URL}/d/{SRE_UID}"


def prom_q(ref, expr, instant=True, rng=600):
    return {"refId": ref, "relativeTimeRange": {"from": rng, "to": 0}, "datasourceUid": "prometheus",
            "model": {"refId": ref, "expr": expr, "instant": instant, "range": not instant,
                      "datasource": PROM, "intervalMs": 15000, "maxDataPoints": 43200}}


def math(ref, expression):
    return {"refId": ref, "relativeTimeRange": {"from": 0, "to": 0}, "datasourceUid": "__expr__",
            "model": {"refId": ref, "type": "math", "expression": expression,
                      "datasource": {"type": "__expr__", "uid": "__expr__"}}}


def threshold(ref, src):
    """Final condition: fire only if src > 0. NaN (no traffic) evaluates to NOT firing."""
    return {"refId": ref, "relativeTimeRange": {"from": 0, "to": 0}, "datasourceUid": "__expr__",
            "model": {"refId": ref, "type": "threshold", "expression": src,
                      "conditions": [{"evaluator": {"type": "gt", "params": [0]}}],
                      "datasource": {"type": "__expr__", "uid": "__expr__"}}}


def rule(uid, title, data, condition, for_, severity, summary, description, runbook,
         traceql=None, logql=None, team="sre", no_data="OK"):
    ann = {"summary": summary, "description": description, "runbook_url": runbook,
           "dashboard": DASH}
    if traceql:
        ann["tempo_traces"] = tempo_link(traceql)
    if logql:
        ann["loki_logs"] = loki_link(logql)
    data = data + [threshold("Z", condition)]
    return {"uid": uid, "title": title, "condition": "Z", "data": data, "for": for_,
            "noDataState": no_data, "execErrState": "Error", "isPaused": False,
            "annotations": ann, "labels": {"severity": severity, "team": team, "service": "mumbai-local"},
            "dashboardUid": SRE_UID}


RUNBOOK = "docs/RUNBOOK.md"
rules = [
    rule("paid-without-ticket", "🚨 Paid without ticket (REFUND_REQUIRED)",
         [prom_q("A", 'sum(increase(ticketing_refund_required_total[5m])) or vector(0)'),
          prom_q("B", 'sum(increase(ticketing_refund_required_inr_total[5m])) or vector(0)'),
          prom_q("L", 'sum(ticketing_limbo_inr) or vector(0)'),
          math("C", "$A > 0")],
         "C", "0s", "critical",
         "{{ printf \"%.0f\" $values.A.Value }} commuter(s) charged without a ticket — ₹{{ printf \"%.0f\" $values.B.Value }} in 5m (₹{{ printf \"%.0f\" $values.L.Value }} total un-refunded)",
         "Gateway approved the payment but seat-service had already released the hold (HOLD_EXPIRED on confirm). "
         "Money is in limbo and must be refunded. Usual cause: payment gateway latency close to / above the 30s hold. "
         "Open the traces: booking.refund_required span → payment.gateway.charge duration → seat.hold_lost link → seat.expiry_sweep.",
         RUNBOOK + "#paid-without-ticket", traceql=TQL_LIMBO,
         logql='{service_name="booking-service"} | error_code="REFUND_REQUIRED"', team="payments"),

    rule("gateway-slo-burn", "🔥 Payment gateway SLO burn rate (fast)",
         [prom_q("A", '(1 - (sum(rate(ticketing_gateway_requests_total{outcome="approved"}[5m])) / '
                      'clamp_min(sum(rate(ticketing_gateway_requests_total[5m])), 0.0001))) / 0.01'),
          prom_q("B", '(1 - (sum(rate(ticketing_gateway_requests_total{outcome="approved"}[30m])) / '
                      'clamp_min(sum(rate(ticketing_gateway_requests_total[30m])), 0.0001))) / 0.01', rng=1800),
          prom_q("T", 'sum(increase(ticketing_gateway_requests_total[5m])) or vector(0)'),
          math("C", "($A > 10) && ($B > 5) && ($T >= 10)")],
         "C", "1m", "critical",
         "Gateway failing: burning error budget {{ printf \"%.1f\" $values.A.Value }}x (5m) / {{ printf \"%.1f\" $values.B.Value }}x (30m)",
         "Gateway success SLO is 99%. Multi-window burn (5m > 10x AND 30m > 5x) with a low-traffic guard "
         "(>= 10 gateway calls in 5m). Check error_code breakdown (GATEWAY_DOWN / INTERMITTENT / MYSTERY / TIMEOUT).",
         RUNBOOK + "#gateway-slo", traceql='{ name = "payment.gateway.charge" && status = error }',
         logql='{service_name="payment-service"} | gateway_outcome!="approved"', team="payments"),

    rule("gateway-latency-slo", "🐢 Payment gateway p95 latency > 2s",
         [prom_q("A", '(histogram_quantile(0.95, sum by (le) (rate(ticketing_gateway_duration_seconds_bucket[5m]))) >= 0) or vector(0)'),
          prom_q("T", 'sum(increase(ticketing_gateway_requests_total[5m])) or vector(0)'),
          math("C", "($A > 2) && ($T >= 10)")],
         "C", "2m", "warning",
         "Gateway p95 = {{ printf \"%.2f\" $values.A.Value }}s (SLO 2s)",
         "Slow gateway calls hold the pay lock and eat into the 30s seat hold; sustained slowness leads to "
         "REFUND_REQUIRED. Exemplars on the gateway latency panel open the slowest traces.",
         RUNBOOK + "#gateway-latency", traceql='{ name = "payment.gateway.charge" && duration > 2s }',
         team="payments"),

    rule("hold-expiry-spike", "⏳ High seat hold-expiry spike",
         [prom_q("A", 'sum(increase(ticketing_seat_hold_expiries_total[5m])) or vector(0)'),
          prom_q("H", 'sum(increase(ticketing_seat_holds_total{result="held"}[5m])) or vector(0)'),
          math("C", "($H >= 5) && ($A > 0.3 * $H)")],
         "C", "2m", "warning",
         "{{ printf \"%.0f\" $values.A.Value }} seats expired vs {{ printf \"%.0f\" $values.H.Value }} holds in 5m",
         "More than 30% of holds are expiring unpaid (guard: >= 5 holds in 5m). Commuters are abandoning or payments "
         "are too slow/failing. Correlate with gateway latency; expiry sweep spans link to the original bookings.",
         RUNBOOK + "#hold-expiry", traceql='{ name = "seat.expiry_sweep" }',
         logql='{service_name="seat-service"} |= "hold expired"'),

    rule("service-5xx", "❌ Service 5xx error ratio > 5%",
         [prom_q("A", '(sum by (service_name) (rate(http_server_request_duration_seconds_count{http_response_status_code=~"5.."}[5m])) / '
                      'clamp_min(sum by (service_name) (rate(http_server_request_duration_seconds_count{http_route!="/health"}[5m])), 0.0001)) '
                      'or (0 * sum by (service_name) (rate(http_server_request_duration_seconds_count{http_route!="/health"}[5m])))'),
          prom_q("T", 'sum by (service_name) (increase(http_server_request_duration_seconds_count{http_route!="/health"}[5m]))'),
          math("C", "($A > 0.05) && ($T >= 10)")],
         "C", "2m", "warning",
         "{{ $labels.service_name }} 5xx ratio {{ with $values.A }}{{ humanizePercentage .Value }}{{ end }}",
         "Per-service 5xx ratio with a 10-request traffic guard. Open Tempo filtered on the service and status=error.",
         RUNBOOK + "#service-5xx", traceql='{ status = error && kind = server }'),

    rule("notification-drops", "📭 Notification drops > 20%",
         [prom_q("A", 'sum(increase(ticketing_notification_dispatch_total{result="failed"}[5m])) or vector(0)'),
          prom_q("T", 'sum(increase(ticketing_notification_dispatch_total[5m])) or vector(0)'),
          math("C", "($T >= 5) && ($A > 0.2 * $T)")],
         "C", "2m", "warning",
         "{{ printf \"%.0f\" $values.A.Value }}/{{ printf \"%.0f\" $values.T.Value }} confirmations not delivered (5m)",
         "Booking still succeeds (best-effort), but commuters do not get their ticket message. "
         "Check notification-service latency/503s.",
         RUNBOOK + "#notification-drops", traceql='{ resource.service.name = "notification-service" && status = error }'),

    rule("duplicate-storm", "🔁 Double-tap / duplicate-booking storm",
         [prom_q("A", 'sum(increase(ticketing_idempotency_events_total{result!="replay"}[5m])) or vector(0)'),
          prom_q("P", 'sum(increase(ticketing_payments_total[5m])) or vector(0)'),
          math("C", "($A >= 20) && ($A > 0.25 * $P)")],
         "C", "2m", "warning",
         "{{ printf \"%.0f\" $values.A.Value }} idempotency conflicts vs {{ printf \"%.0f\" $values.P.Value }} pay attempts (5m)",
         "More than 25% of pay attempts are double-tap conflicts (409 in-progress / 422 key reuse). Normal rush-hour "
         "baseline is ~15%. Not money-losing (idempotency holds) but signals UX / latency trouble: slow payments make "
         "commuters tap again. Seat contention (SEAT_UNAVAILABLE) is excluded on purpose - it is normal at rush hour.",
         RUNBOOK + "#duplicate-storm", traceql='{ span.idempotency.result =~ ".+_4.." }'),
]

alerting = {
    "apiVersion": 1,
    "groups": [{"orgId": 1, "name": "mumbai-local-slo", "folder": "Mumbai Local SRE", "interval": "30s",
                "rules": rules}],
    "policies": [{"orgId": 1, "receiver": "mumbai-local-sre",
                  "group_by": ["alertname", "service_name"],
                  "group_wait": "10s", "group_interval": "1m", "repeat_interval": "30m"}],
    "contactPoints": [{"orgId": 1, "name": "mumbai-local-sre", "receivers": [{
        "uid": "mumbai-local-webhook", "type": "webhook",
        "settings": {"url": "http://alert-sink:8080/alerts", "httpMethod": "POST"},
        "disableResolveMessage": False}]}],
}

out_d = ROOT / "dashboards"
out_d.mkdir(parents=True, exist_ok=True)
(out_d / "mumbai-local-sre.json").write_text(json.dumps(sre, indent=2, ensure_ascii=False), encoding="utf-8")
(out_d / "telemetry-pipeline.json").write_text(json.dumps(pipeline, indent=2, ensure_ascii=False), encoding="utf-8")
out_a = ROOT / "provisioning" / "alerting"
out_a.mkdir(parents=True, exist_ok=True)
# NB: Grafana 11 does NOT env-interpolate alerting provisioning files: write $ as-is
(out_a / "mumbai-local-alerts.json").write_text(
    json.dumps(alerting, indent=2, ensure_ascii=False), encoding="utf-8")
print("wrote", len(sre["panels"]), "SRE panels,", len(pipeline["panels"]), "pipeline panels,", len(rules), "alert rules")

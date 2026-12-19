# Mumbai Local Ticketing — Observability Runbook & Judging Demo

> Track 3 solution. Everything is provisioned as code: `docker compose up --build -d` gives you
> instrumented services, a tuned Collector, correlated datasources, 2 dashboards, 7 alert rules
> and an alert webhook receiver. Grafana: http://localhost:3000 (anonymous admin).

## 1. Architecture

```
commuter ─► booking-service ──► seat-service ──► MySQL (seat_db)       every hop: W3C traceparent
                 │      └─────► payment-service ──► mock-gateway         (httpx auto-instrumented)
                 │                     └──► MySQL (payment_db)          every query: db span
                 └────────────► notification-service ──► MySQL          (SQLAlchemy, no bound values)
   all 5 services ──OTLP/HTTP──► OTel Collector ──► Tempo  (tail-sampled traces)
   (traces+metrics+logs,          │  drop /health      ├─► Prometheus (RED + ₹ business SLIs, exemplars)
    PII masked in-process)        │  redact PII (2nd)  └─► Loki (OTLP logs, 3 index labels)
                                  │  spanmetrics + servicegraph from 100% of spans
   Grafana ◄── exemplar → trace → logs → metrics (all linked) ◄── mcp-grafana ◄── AI assistant
```

## 2. Deliverable → proof (show the judges)

| # | Deliverable | Where it lives | How to prove it live |
|---|---|---|---|
| 1 | End-to-end traces, all 5 services + MySQL | `services/_shared/telemetry.py`, business spans in `booking_flow.py`, `payment-service/app/rules.py`, `seat-service/app/rules.py` | Explore → Tempo → `{ span.booking.id = "<id>" }` → one waterfall: booking → payment → mock-gateway, seat, notification, every SQL statement |
| 1 | `expiry_job` + REFUND_REQUIRED linked to the booking | seat-service stores the hold's `traceparent` in `seats.hold_traceparent`; `seat.expiry_sweep` span has a **Span Link per released booking**; `seat.hold_lost` links to the original hold + the sweep | TraceQL `{ name = "seat.expiry_sweep" }` → Links tab → jump to the booking that placed the hold |
| 1 | PII masked before Tempo/Loki | in-process `PiiRedactingSpanProcessor` + `PiiLogFilter`; Collector `transform/redact_pii` (2nd line) | Loki: `{service_namespace="mumbai-local"} \|= "@gmail.com"` → **0 lines**. Spans only carry `customer.email_masked = r***@gmail.com` + `customer.ref = cust_<sha256>` |
| 2 | RED + business SLIs, bounded labels | `booking-service/app/business_metrics.py` (+ payment/seat/notification counters) | Pipeline dashboard: "Highest-cardinality ticketing metric" ≈ 90 series. Labels are only `route_corridor/status/outcome/stage/result/error_code`. Collector `transform/cardinality_guard` strips `bookingId/seat_no/email/idem_key` even if someone adds them |
| 2 | ₹ in limbo | `ticketing_limbo_inr` (gauge from `booking_db.refund_required_at`), `ticketing_refund_required_inr_total` | SRE dashboard stat "₹ in limbo NOW" — reconciles exactly with `SELECT SUM(amount) FROM bookings WHERE refund_required_at IS NOT NULL` |
| 2 | Exemplars | SDK trace-based exemplars → Collector Prometheus exporter (OpenMetrics) → Grafana `exemplarTraceIdDestinations` | Gateway latency panel → click a diamond → Tempo trace opens |
| 3 | Logs ↔ traces | OTLP logs carry `trace_id`/`span_id`; `correlationId`, `bookingId`, `error_code`, `route_corridor` are structured metadata (not labels) | Loki line → "Open trace" button; Tempo span → "Logs for this span" |
| 3 | Collector hygiene + savings | `observability/otel-collector-config.yml` | Dashboard **Telemetry Pipeline — Hygiene & Savings**: health-probe + DB-pool noise spans and 2xx access logs dropped, routine reads sampled 20 %; errors / slow / REFUND_REQUIRED / every booking transaction kept 100 % |
| 4 | SRE dashboards | `scripts/gen_grafana.py` → `observability/grafana/dashboards/*.json` | "Mumbai Local SRE — Booking Funnel, Gateway & ₹ at Risk" |
| 4 | Actionable alerts with noise guards + drill-down | `observability/grafana/provisioning/alerting/mumbai-local-alerts.json` | Alerting → each rule has `tempo_traces`, `loki_logs`, `dashboard` links; webhook deliveries: `docker compose logs -f alert-sink` |
| 5 | mcp-grafana | `.mcp.json` (Claude Code), `scripts/test_mcp_grafana.py` | Ask the assistant the prompts in §5 |

### Tail-sampling policy (what is always kept)
errors · `ticketing.refund_required=true` · latency > 1 s · any `app.error_code` (409/422/503) ·
every booking transaction (create, pay, cancel, seat hold/confirm/release, payment, gateway charge) —
so every Span Link from an expiry sweep or REFUND_REQUIRED lands on a stored trace · expiry sweeps that
released holds · admin/fault-injection calls · **20 % of routine reads** (seat maps, booking lookups).
Span metrics + service graph are computed **before** sampling, so RED numbers stay exact.

## 3. Five-minute judging demo (script)

1. **Baseline (30 s)** — open the SRE dashboard. "All green: payment success high, gateway p95 well under 1 s, no new REFUND_REQUIRED."
   Start traffic: `.\scripts\chaos.ps1 -Traffic rush -Rps 3 -Duration 600`
2. **Judges inject chaos** (or we do: `.\scripts\chaos.ps1 -Gateway mystery`).
3. **Detect (≤ 1-2 min)** — Alerting / alert-sink shows *Gateway p95 > 2s*, *SLO burn*, then
   *Paid without ticket — N commuters, ₹X*. A red "admin action" annotation marks the change.
4. **Diagnose with Grafana** — gateway latency panel → click an exemplar → waterfall shows
   `payment.gateway.charge` = 4 s while every other span is ms → failing hop = payment-service → mock-gateway.
   Outcome panel shows `MYSTERY_GATEWAY_FAILURE` share.
5. **Prove impact** — "₹ at risk" row: REFUND_REQUIRED table → open trace → `booking.refund_required`
   span has `booking.id`, `booking.amount_inr`, `payment.id`; `seat.hold_lost` → Links → original hold trace
   + the `seat.expiry_sweep` that released the seat. Paste the bookingId into the dashboard variable → every
   log line from all 5 services for that booking (masked).
6. **Ask the AI (mcp-grafana)** — §5 prompts. It answers from live Prometheus/Loki/Tempo.
7. **Recover** — `.\scripts\chaos.ps1 -Reset`; burn rate falls, alerts resolve (✅ in alert-sink).

## 4. Fault signatures (what each chaos looks like)

| Injected | Gateway outcome panel | Latency | Limbo ₹ | Alerts that fire |
|---|---|---|---|---|
| `down` | 100 % `gateway_error GATEWAY_DOWN`, pay → 503 | fast | none | SLO burn, 5xx (payment, gateway, booking), later hold-expiry spike |
| `slow` | `timeout GATEWAY_TIMEOUT` (gateway sleeps 10 s > 5 s timeout) | capped at 5 s | possible ghost approvals | latency SLO, burn, 5xx |
| `flaky` | ~27 % `GATEWAY_INTERMITTENT_FAILURE` | 30 % calls 2-6 s | some | burn, latency |
| `limbo` | 100 % approved | every call ≈ 3.5 s (flat p50 = p95) | **yes** for payments near hold end | Paid without ticket, latency |
| `mystery` | ~15 % `MYSTERY_GATEWAY_FAILURE` | uniform 1.5-4.5 s | yes | latency, burn, Paid without ticket |
| notification degrade | gateway fine; `notification.dropped` span events | pay latency + delay | none | Notification drops, 5xx (notification) |
| container stopped (e.g. `docker stop seat-service`) | — | — | — | 5xx (booking: `SEAT_SERVICE_UNAVAILABLE`), client spans with connect errors; service map edge turns red |

## 5. mcp-grafana

**Claude Code** (this repo): `.mcp.json` already registers it — open Claude Code in the repo, approve the
`grafana` server. **Claude Desktop**: add to `claude_desktop_config.json`:
```json
{ "mcpServers": { "grafana": { "command": "docker",
  "args": ["run","--rm","-i","-e","GRAFANA_URL=http://host.docker.internal:3000","mcp/grafana","-t","stdio"] } } }
```
Smoke test: `python scripts/test_mcp_grafana.py`.

Prompts that work well live:
- "Using Grafana, which Mumbai Local alerts are firing right now and since when?"
- "Query Prometheus: gateway p95 latency and calls by outcome/error_code for the last 10 minutes. Which hop is failing?"
- "Find REFUND_REQUIRED logs in Loki from the last 15 minutes. List bookingId, route_corridor, amount_inr, and the total ₹."
- "Search Tempo through the Grafana datasource proxy (`/api/datasources/proxy/uid/tempo/api/search`) for `{ span.ticketing.refund_required = true }` and summarise the slowest trace's spans."
- "Show ticketing_limbo_inr by corridor right now and compare with ticketing_revenue_inr_total over the last hour."

## 6. Alert runbook

### paid-without-ticket
Money taken, no ticket. Open `tempo_traces` link → `payment.gateway.charge` duration vs
`booking.hold_seconds_left` on `booking.pay`. Fix gateway latency; refund the listed bookings
(`SELECT id, amount, payment_id FROM booking_db.bookings WHERE refund_required_at IS NOT NULL`).
### gateway-slo
99 % success SLO, multi-window burn (5 m > 10× and 30 m > 5×, ≥ 10 calls). Break down by `error_code`.
### gateway-latency
p95 > 2 s for 2 m with ≥ 10 calls. Slow gateway eats the 30 s hold → precursor of REFUND_REQUIRED.
### hold-expiry
> 30 % of holds expiring unpaid (≥ 5 holds). Correlate with gateway latency / failures; expiry sweep spans link to bookings.
### service-5xx
Per-service 5xx ratio > 5 % (≥ 10 requests). Tempo: `{ resource.service.name = "<svc>" && status = error }`.
### notification-drops
> 20 % of confirmations not delivered (≥ 5). Booking unaffected (best effort); check notification-service.
### duplicate-storm
Idempotency conflicts > 25 % of pay attempts (≥ 20). Rush-hour baseline ≈ 15 %. Usually caused by slow payments (commuters tap again).

## 7. Operating

```powershell
docker compose up --build -d                 # everything
python scripts/gen_grafana.py                # after editing dashboards/alerts (Grafana reloads dashboards in 30 s; restart grafana for alerts)
python scripts/sync_shared.py                # after editing services/_shared/*.py, then rebuild
.\scripts\chaos.ps1 -Status | -Reset | -ResetTickets | -Gateway <mode> | -Limbo | -Traffic rush
docker compose logs -f alert-sink            # delivered alert notifications
```

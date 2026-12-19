"""Smoke-test mcp-grafana over stdio: list tools, then run a live PromQL + LogQL query.
    python scripts/test_mcp_grafana.py
"""
import json, subprocess, sys

cmd = ["docker", "run", "--rm", "-i", "-e", "GRAFANA_URL=http://host.docker.internal:3000",
       "mcp/grafana", "-t", "stdio"]
p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     text=True, encoding="utf-8")
_id = 0


def call(method, params=None, notify=False):
    global _id
    msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if not notify:
        _id += 1
        msg["id"] = _id
    p.stdin.write(json.dumps(msg) + "\n"); p.stdin.flush()
    if notify:
        return None
    while True:
        line = p.stdout.readline()
        if not line:
            sys.exit("mcp-grafana exited: " + p.stderr.read()[-2000:])
        resp = json.loads(line)
        if resp.get("id") == _id:
            return resp


call("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "smoke-test", "version": "1"}})
call("notifications/initialized", notify=True)
tools = [t["name"] for t in call("tools/list")["result"]["tools"]]
print(f"{len(tools)} tools:", ", ".join(sorted(tools)))


def tool(name, args):
    r = call("tools/call", {"name": name, "arguments": args})
    if "error" in r:
        return "ERROR " + json.dumps(r["error"])[:400]
    return "\n".join(c.get("text", "") for c in r["result"]["content"])[:700]


print("\n--- query_prometheus: INR in limbo by corridor")
print(tool("query_prometheus", {"datasourceUid": "prometheus", "expr": "sum by (route_corridor) (ticketing_limbo_inr)",
                                "queryType": "instant", "startTime": "now", "endTime": "now"}))
print("\n--- query_loki_logs: REFUND_REQUIRED")
print(tool("query_loki_logs", {"datasourceUid": "loki", "limit": 2,
                               "logql": '{service_name="booking-service"} | error_code="REFUND_REQUIRED"'}))
print("\n--- list_alert_rules")
print(tool("list_alert_rules", {}))
p.terminate()

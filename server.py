"""HTTP front door (MCP Streamable HTTP, JSON responses) for the Sim Hours SANDBOX run: serves on $PORT.

POST /  or /mcp : JSON-RPC (initialize, tools/list, tools/call)
POST /webhook   : outbound world events (approval.decided, refund.settled)
GET  /health
Signatures are checked only when ENFORCE_SIGNATURES=1 and SIMHOURS_SIGNING_SECRET is set.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import harness

log = logging.getLogger("server")
SECRET = os.getenv("SIMHOURS_SIGNING_SECRET", "")
ENFORCE = os.getenv("ENFORCE_SIGNATURES") == "1" and bool(SECRET)
_seen, _lock = {}, threading.Lock()

SCHEMAS = {
    "describe": {"type": "object", "properties": {}},
    "submit_order": {"type": "object", "properties": {k: {} for k in (
        "order_id", "run_id", "kind", "product_id", "client_name", "request_text", "world", "virtual_now", "model_gateway")},
        "required": ["order_id", "run_id", "kind", "client_name", "request_text", "world", "virtual_now"]},
    "order_status": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
    "deliver": {"type": "object", "properties": {k: {} for k in ("product_id", "request_id", "kind", "virtual_now", "payload")},
                "required": ["product_id", "request_id", "kind", "virtual_now", "payload"]},
}


def verify(headers, body: bytes) -> bool:
    if not ENFORCE:
        return True
    wid, ts, sig = headers.get("webhook-id"), headers.get("webhook-timestamp"), headers.get("webhook-signature")
    if wid and ts and sig:
        try:
            if abs(time.time() - int(ts)) > 300:
                return False
            key = base64.b64decode(SECRET.split("_", 1)[1]) if SECRET.startswith("whsec_") else SECRET.encode()
            want = base64.b64encode(hmac.new(key, f"{wid}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
            return any(hmac.compare_digest(want, p.split(",", 1)[-1]) for p in sig.split())
        except Exception:  # noqa: BLE001
            return False
    legacy = headers.get("X-SimHours-Signature", "")
    try:
        parts = dict(x.split("=", 1) for x in legacy.split(","))
        want = hmac.new(SECRET.encode(), f"{parts['t']}.".encode() + body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(want, parts["v1"])
    except Exception:  # noqa: BLE001
        return False


def rpc(msg):
    m, mid, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None:
        return None
    if m == "initialize":
        res = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
               "serverInfo": {"name": "delivery-harness", "version": "1.0.0"}}
    elif m == "tools/list":
        res = {"tools": [{"name": n, "description": n, "inputSchema": s} for n, s in SCHEMAS.items()]}
    elif m == "tools/call":
        name, args = p.get("name"), p.get("arguments") or {}
        try:
            out = harness.TOOLS[name](args)
            res = {"content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out}
        except Exception as e:  # noqa: BLE001
            log.exception("tool %s failed", name)
            res = {"isError": True, "content": [{"type": "text", "text": str(e)[:300]}]}
    elif m == "ping":
        res = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {m}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj=None, extra=None):
        data = b"" if obj is None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(200, {"ok": True}) if self.path.startswith("/health") else self._send(404, {"error": "not found"})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not verify(self.headers, body):
            return self._send(401, {"error": "bad signature"})
        wid = self.headers.get("webhook-id")
        with _lock:
            if wid and wid in _seen:                       # a retry re-sends the same webhook-id: return the first result
                return self._send(*_seen[wid])
        try:
            msg = json.loads(body or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})
        if self.path.startswith("/webhook"):
            out = (200, harness.handle_webhook(msg), None)
        else:
            r = rpc(msg)
            extra = {"Mcp-Session-Id": "s1"} if msg.get("method") == "initialize" else None
            out = (202, None, None) if r is None else (200, r, extra)
        if wid:
            with _lock:
                _seen[wid] = out
        self._send(*out)

    def log_message(self, fmt, *a):
        log.debug(fmt, *a)


def main():
    port = int(os.getenv("PORT", "8080"))
    threading.Thread(target=harness.approval_poller, daemon=True).start()
    log.info("front door listening on :%s (mode=%s, signatures enforced=%s)", port, harness.MODE, ENFORCE)
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()


if __name__ == "__main__":
    main()

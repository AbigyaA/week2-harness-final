"""Minimal MCP client over Streamable HTTP (JSON-RPC). No SDK needed, only `requests`."""
import json
import threading

import requests


class ToolError(Exception):
    """The MCP tool ran but returned an error (isError) or a JSON-RPC error."""


class MCPClient:
    def __init__(self, url: str, token: str, timeout: float = 60.0):
        self.url = url
        self.token = token
        self.timeout = timeout
        self.sid = None
        self._id = 0
        self._ready = False
        self._lock = threading.Lock()
        self._init_lock = threading.Lock()
        self.http = requests.Session()

    # ---------- low level ----------
    def _headers(self):
        h = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        return h

    def _next_id(self):
        with self._lock:
            self._id += 1
            return self._id

    @staticmethod
    def _parse(resp, want_id):
        if resp.status_code == 202 or not resp.content:
            return None
        ctype = resp.headers.get("Content-Type", "")
        if "text/event-stream" in ctype:
            found = None
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if not data:
                        continue
                    try:
                        msg = json.loads(data)
                    except ValueError:
                        continue
                    if isinstance(msg, dict) and msg.get("id") == want_id:
                        return msg
                    found = msg
            return found
        return resp.json()

    def _rpc(self, method, params=None, notify=False, timeout=None):
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        rid = None
        if not notify:
            rid = self._next_id()
            payload["id"] = rid
        r = self.http.post(self.url, json=payload, headers=self._headers(),
                           timeout=timeout or self.timeout)
        if r.status_code >= 400:
            raise requests.HTTPError(f"HTTP {r.status_code}: {r.text[:300]}", response=r)
        if method == "initialize":
            self.sid = r.headers.get("Mcp-Session-Id") or r.headers.get("mcp-session-id")
        if notify:
            return None
        msg = self._parse(r, rid)
        if msg and "error" in msg:
            raise ToolError(json.dumps(msg["error"]))
        return (msg or {}).get("result")

    def _ensure(self):
        with self._init_lock:
            if self._ready:
                return
            self.sid = None
            self._rpc("initialize", {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "halden-harness", "version": "0.1"},
            })
            self._rpc("notifications/initialized", notify=True)
            self._ready = True

    def _reset(self):
        with self._init_lock:
            self._ready = False
            self.sid = None

    # ---------- public ----------
    def list_tools(self):
        self._ensure()
        res = self._rpc("tools/list", {}) or {}
        return res.get("tools", [])

    def call(self, name, arguments=None, timeout=None):
        """Call a tool. Returns parsed JSON (dict/list) or text. Raises ToolError."""
        self._ensure()
        params = {"name": name, "arguments": arguments or {}}
        try:
            res = self._rpc("tools/call", params, timeout=timeout)
        except requests.HTTPError as e:
            code = getattr(e.response, "status_code", 0)
            if code in (400, 404):  # session probably expired: re-initialise once
                self._reset()
                self._ensure()
                res = self._rpc("tools/call", params, timeout=timeout)
            else:
                raise
        res = res or {}
        text = ""
        for c in res.get("content", []) or []:
            if c.get("type") == "text":
                text += c.get("text", "")
        if res.get("isError"):
            raise ToolError(text or json.dumps(res))
        if res.get("structuredContent") is not None:
            return res["structuredContent"]
        try:
            return json.loads(text)
        except ValueError:
            return text

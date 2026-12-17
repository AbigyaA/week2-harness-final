"""Talks to the Sim Hours world (help desk, payments, team chat, ...).

Tool argument names are read from the world's own tools/list schema, so if a
parameter is called `body` instead of `text`, we still send the right one.
"""
import json
import logging
import time

import requests

from mcp_client import MCPClient, ToolError

log = logging.getLogger("world")

# logical argument name -> possible real names, in order of preference
ALIASES = {
    "ticket_id": ["ticket_id", "ticket", "id"],
    "order_id": ["order_id", "order", "id"],
    "text": ["text", "body", "message", "content", "note"],
    "status": ["status"],
    "amount": ["amount", "amount_cents", "cents"],
    "line": ["line_id", "line", "line_index", "item_id", "sku"],
    "idempotency_key": ["idempotency_key"],
    "channel": ["channel", "channel_name"],
    "subject": ["subject", "title"],
    "summary": ["summary", "reason", "description", "details", "text", "message"],
    "customer": ["customer", "customer_id", "customer_email", "email"],
    "days": ["days", "n_days", "window_days"],
    "approval_id": ["approval_id", "id"],
    "reason": ["reason", "note", "memo"],
    "email": ["email", "customer_email", "customer"],
    "query": ["query", "q", "email"],
}

def unwrap(res):
    """The world answers {ok, data:{status, replayed, response}, error, grade}. Return the useful part."""
    if isinstance(res, dict) and "ok" in res and "data" in res and "error" in res:
        if not res["ok"] or res.get("error"):
            raise ToolError(json.dumps(res.get("error") or res)[:500])
        d = res["data"]
        if isinstance(d, dict) and "response" in d and "status" in d:
            if d.get("status") != "ok":
                raise ToolError(json.dumps(d)[:500])
            return d["response"]
        return d
    return res


TRANSIENT = ("503", "502", "504", "unavailable", "temporar", "timeout", "timed out",
             "try again", "brownout", "overload", "connection")


def is_transient(exc: Exception) -> bool:
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    s = str(exc).lower()
    return any(t in s for t in TRANSIENT)


class World:
    def __init__(self, mcp_url: str, token: str, name: str = "world"):
        self.mcp_url = mcp_url
        self.name = name
        self.client = MCPClient(mcp_url, token, timeout=40)
        self.schemas = {}
        self._loaded = False

    def load(self):
        if self._loaded:
            return
        tools = self.client.list_tools()
        self.schemas = {t["name"]: (t.get("inputSchema") or {}) for t in tools}
        self._loaded = True
        log.info("%s tools: %s", self.name, sorted(self.schemas))

    def tools_dump(self):
        self.load()
        return self.schemas

    # ---- argument mapping ----
    def map_args(self, tool, logical):
        self.load()
        schema = self.schemas.get(tool) or {}
        props = schema.get("properties") or {}
        args = {}
        for k, v in logical.items():
            if v is None:
                continue
            if k == "channel":
                v = str(v).lstrip("#")
            if not props:
                args[ALIASES.get(k, [k])[0]] = v
                continue
            name = next((a for a in ALIASES.get(k, [k]) if a in props and a not in args), None)
            if name is None and k in props and k not in args:
                name = k
            if name is None:
                log.debug("%s: no parameter for '%s' (schema has %s)", tool, k, list(props))
                continue
            args[name] = v
        missing = [r for r in (schema.get("required") or []) if r not in args]
        if missing:
            log.warning("%s: required parameter(s) %s not filled. Schema: %s",
                        tool, missing, json.dumps(schema)[:600])
        return args

    # ---- calls ----
    def call(self, tool, retries=6, **logical):
        args = self.map_args(tool, logical)
        return self.raw(tool, args, retries)

    def raw(self, tool, args, retries=6):
        delay = 1.0
        for attempt in range(retries):
            try:
                res = unwrap(self.client.call(tool, args))
                log.info("CALL %s %s -> %s", tool, json.dumps(args)[:300], str(res)[:300])
                return res
            except Exception as e:  # noqa: BLE001
                if is_transient(e) and attempt < retries - 1:
                    log.warning("%s transient error (%s), retry in %.0fs", tool, e, delay)
                    time.sleep(delay)
                    delay = min(delay * 2, 8)
                    continue
                log.error("CALL %s %s FAILED: %s", tool, json.dumps(args)[:300], e)
                raise

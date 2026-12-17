"""OpenAI-compatible chat client. In the Sim Hours sandbox it uses the gateway addresses it is given."""
import os
import time

import requests


class LLMError(Exception):
    def __init__(self, msg, fatal=False):
        super().__init__(msg)
        self.fatal = fatal


class LLM:
    def __init__(self, base_url=None, api_key=None):
        self.base = (base_url or os.getenv("SIMHOURS_MODEL_OPENAI_BASE_URL") or os.getenv("LLM_BASE_URL")
                     or "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
        self.key = api_key or os.getenv("SIMHOURS_MODEL_API_KEY") or os.getenv("LLM_API_KEY") or ""
        if not self.key:
            print("WARNING: LLM_API_KEY is empty. Put your Google AI Studio key in .env")

    def chat(self, model, messages, temperature=0.2, max_tokens=8192):
        """Returns (text, {"in": n, "out": n})."""
        last = None
        for attempt in range(4):
            try:
                r = requests.post(f"{self.base}/chat/completions", timeout=240,
                                  headers={"Authorization": f"Bearer {self.key}"},
                                  json={"model": model, "messages": messages,
                                        "temperature": temperature, "max_tokens": max_tokens})
                if r.status_code in (429, 500, 502, 503, 504):
                    raise LLMError(f"HTTP {r.status_code}: {r.text[:200]}")
                if r.status_code >= 400:     # 400/401/403/404: do not retry, show Google's real message
                    raise LLMError(f"HTTP {r.status_code}: {r.text[:400]}", fatal=True)
                j = r.json()
                u = j.get("usage") or {}
                return (j["choices"][0]["message"]["content"] or ""), \
                    {"in": u.get("prompt_tokens", 0), "out": u.get("completion_tokens", 0)}
            except Exception as e:  # noqa: BLE001
                last = e
                if getattr(e, "fatal", False):
                    break
                time.sleep(3 * (attempt + 1))
        raise LLMError(str(last))

"""Lists the model ids your API key can use.   python tools/list_models.py"""
import sys
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import harness  # noqa: F401,E402  (loads .env)
from factory.llm import LLM  # noqa: E402

llm = LLM()
r = requests.get(f"{llm.base}/models", headers={"Authorization": f"Bearer {llm.key}"}, timeout=30)
print("HTTP", r.status_code)
if r.status_code != 200:
    print(r.text[:500])
    raise SystemExit(1)
ids = sorted(m["id"].replace("models/", "") for m in r.json().get("data", []))
for i in ids:
    if i.startswith(("gemini", "gemma")):
        print(i)

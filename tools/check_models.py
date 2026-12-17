"""Checks that every model named in routing.json answers with your key.   python tools/check_models.py"""
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import harness  # noqa: F401,E402  (loads .env)
from factory.llm import LLM  # noqa: E402

routing = json.loads((BASE / "routing.json").read_text(encoding="utf-8"))
models = sorted({m for v in routing["stages"].values() for m in (v["model"], v.get("fallback")) if m})
llm = LLM()
for m in models:
    try:
        text, use = llm.chat(m, [{"role": "user", "content": "Reply with the single word OK."}], max_tokens=200)
        print(f"{m:28} OK   ({use}) {text.strip()[:20]!r}")
    except Exception as e:  # noqa: BLE001
        print(f"{m:28} FAIL {str(e)[:150]}")
